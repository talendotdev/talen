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
- **Canvases and drawings** have a `public_id` too: `F` and 10 random characters, like Slack's file IDs (`<fid:doc_id>` in routes, a field default, so `bulk_create` is fine). Old `/canvases/<int>/` and `/drawings/<int>/` links redirect (`legacy_redirect`), and old links in messages still make cards.
- **Messages** are identified by `ts`, Slack's way: `"1763800000.123456"`, the creation time in seconds and microseconds, unique per conversation (`one_message_per_ts`). `new_message_ts` is a field default (so `bulk_create` gets it too) and strictly increasing within the process, so messages created in the same microsecond still differ. URLs write it as Slack's permalinks do, without the dot: `/w/<slug>/<cid>/p1763800000123456/` (`<ts:message_ts>`). Look messages up with `get_message(conversation, ts)` (which loads `author` and `parent`). Paging, `hx-swap-oob` element ids (`message-<id>`) and live events still use the integer id; only what people see and share uses `ts`.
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
- **Thread URLs:** `/w/<slug>/<cid>/p<ts>/thread/` is both the htmx pane (pushed to the address bar) and, on a direct visit, the full conversation page with the pane open.
- `Message.created_at` is `auto_now_add`, so set a different timestamp with `.update()` after creating (`seed` does this).
- **Mentions** are stored in the body Slack-style: `<@123>` (a Member id, so renames don't break old messages), `<!channel>` and `<!here>`. `chat.markdown` renders them with the member's current name: `attach_mentions` (part of `attach_details`) loads the mentioned members for a whole page in one query, limited to the conversation's workspace, so an id from elsewhere renders as `@unknown`. `mentioned_ids` ignores code spans and blocks. `:shortcode:` text renders as its emoji (`chat.emoji.shortcodes`), outside code. Agents can write both directly.
- **Formatting:** bodies are stored as typed, in Markdown, and rendered per view by the `message_body` filter (`chat/markdown.py`, markdown-it-py). Raw HTML is escaped, `javascript:` and similar links are dropped by markdown-it's link validation, and images only render from Tether's own upload URLs (`UPLOAD_SRC_RE`; others become their alt text), so a message can't make viewers' browsers fetch a remote URL. Markdown rather than Slack's mrkdwn because agents already write it; keep it that way so agents' messages render as they intend. Never mark a body safe any other way.
- **Editing and deleting:** authors edit and delete their own messages. A message with thread replies is soft-deleted (`deleted_at` set, body cleared) and shows as "This message was deleted.", so the thread survives. Other messages are deleted outright, and the response tells htmx to remove the element (`HX-Reswap: delete`).
- **Unread:** a channel is unread when someone else posted a top-level message after the viewer's `ConversationMember.last_read_at`. It's marked read on open, on posting, and when a live message arrives while it's open.
- In async views, attach already-loaded objects to related fields (`message.conversation = conversation`) before calling code that reads them. Otherwise the attribute access is a sync query and raises `SynchronousOnlyOperation`.

## Activity and notifications

- **Activity** (`chat.models.Activity`) is one row per recipient: mentioned (directly, or by `@channel`/`@here` in `detail`), a reply in a thread they're part of, or a reaction to their message (`detail` is the emoji). `chat.notify.record_message` and `record_reaction` create it when the view saves the change, and the view passes the recipients to `publish()` as `Event.activity_for`. Removing a reaction deletes its activity.
- **Who's reached:** a direct mention reaches anyone who can read the conversation (in a public channel that includes people who haven't joined it). `@channel` reaches the channel's members, `@here` those of them with a live connection open (`Hub.online`, from the member id passed to `hub.subscribe`). Nobody gets activity for their own messages.
- **Reading:** opening a conversation (`mark_read`) reads its main-list mentions, opening a thread reads that thread's mentions and replies, and opening an item in the Activity tab (`activity_open`) reads that item. Reactions are read from the Activity tab or with "Mark all read".
- **Badges:** `sidebar_conversations` annotates `mention_count` (unread mentions) for channels and `unread_count` for DMs, and the rail shows unread activity and DMs with unread messages (`rail_counts`). Live, `render_extras` sends the rail badges, the sidebar entry and the Activity list out of band to anyone in `activity_for` (and the rail to the recipient of a DM). It runs one extra message query per event per connection; fine at this scale, worth revisiting with LISTEN/NOTIFY.
- **Preferences** (`ConversationMember.notify`): `mentions` (the default), `all` or `mute`. Muted channels are dimmed and never bold in the sidebar but still badge mentions. They decide desktop notifications (`chat.notify.notification_for`): DMs always notify; channels notify for activity, and for every top-level message under `all`; never when muted.
- **Desktop notifications** are a second SSE event type, `notify`, with a JSON payload (title, body, url, tag). The browser plays a chime for each (unless you're looking at that conversation) and only shows the desktop notification when the page isn't in front (tether.js).
- **Jumping to a message:** `message_url` is the conversation with `?message=<ts>` or the thread with `?reply=<ts>` (it needs a reply's `parent` loaded, for the thread's ts). `permalink` is the lasting link (Copy link): `/p<ts>/`, which redirects to `message_url` when visited. `conversation_view` loads a page around an older message (`load_page_around`) and marks it `data-highlight`.

## Profiles and sidebar sections

- **Profiles** (`workspaces/profiles.py`): `Member.display_name` (shown everywhere), `full_name`, `title`, `timezone` (copied from the browser's `tz` cookie when a page loads, for "local time") and `managers` (self-declared; the reverse is `reports`). Everyone edits their own profile and admins edit agents' (`EDIT_PROFILE`). Saving refreshes the page, because names appear everywhere; other people see a new name on their next load.
- **Custom profile fields** (`ProfileField`, `ProfileValue`) are defined by admins (`MANAGE_PROFILE_FIELDS`) and filled in by each member. Values are text: Markdown for text fields (rendered inline with `markdown_inline`), ISO dates, or URLs. `ProfileForm` builds a form field per ProfileField and takes the manager choices as a list, so validating it needs no queries in async views.
- **Sidebar sections** (`SidebarSection`) belong to one member and can hold channels and DMs. The member's `ConversationMember.section` places a conversation in one, and None means the default Channels or Direct messages. `sidebar_groups` splits the sidebar for `chat/shell.html#home_nav`. Every change answers with the whole `#sidebar-nav`.

## Canvases and drawings

- `chat.documents` holds both. `Canvas.body` is Markdown, like messages, so agents can read and write canvases as text. `Drawing.elements` is the Excalidraw scene's element list. Both have a `version` bumped on every saved change.
- **Access:** a document in a conversation follows it: readers of the conversation can view, members can edit (not while archived). A standalone document (no conversation) is the whole workspace's. The creator and admins delete (`DELETE_DOCUMENT`). `load_document` returns 404 when the member can't read it. A conversation's documents are all in its Files tab; tabs (next section) only pin some of them.
- **Saving canvases** is compare-and-set on `version`: a save names the version it started from, and an `UPDATE … WHERE version = …` decides the winner. The loser gets 409 with the current state.
- **Saving drawings** merges per element: the higher `version` wins, and on a tie the lower `versionNonce`, which is what Excalidraw's collaboration does. The write is compare-and-set too, retried a few times if another save lands in between.
- **Previews** are client-generated SVG. They're user-controlled markup, so `drawing_preview` serves them with `Content-Security-Policy: … sandbox` and `nosniff`, and pages only use them in `<img>`.
- **Live:** saves publish a `doc.updated` Event with `payload` (kind, id, version, by). `events_view` sends it as a `doc` SSE event to viewers who can read the document's conversation.
- **Cards:** links to `/w/<slug>/canvases/<id>/` or `/drawings/<id>/` in a message render as cards (`attach_documents`, part of `attach_details`). The title only shows when everyone who can read the message may read the document; otherwise the card says it's in a private conversation.
- **Deleting:** from the document's own menu, a tab's right-click menu, the Files tab, or a right-click in the rail's Files list (`file_menu`, which covers uploads too). `document_delete` returns to `next` when given (and safe), so deleting from a list stays on that list.
- **Sharing** (`document_share`) posts the document's link, with an optional note, as the member, in a conversation they're in.

## Lists (tasks)

- `chat.tasks`, models `TaskList` (a Document, like canvases and drawings: `F…` id, `/lists/<id>/`, tabs, Files, cards, sharing), `Task` and `TaskEvent`. Modelled on Vercel Board's tasks: claim under a lease, renew, release, complete; dependencies; labels (`kind=bug`); and a log of who did what.
- A task's status isn't stored: `decorate` works it out (done, claimed while the lease is live, blocked while a dependency isn't done, else ready). So an expired lease needs no job to clear it: the task simply reads as ready, and the next claim overwrites the old claimer.
- Claiming is a conditional `UPDATE` (no live lease held by anyone else), so two people claiming at once can't both win; the loser gets 409. Blocked and done tasks can't be claimed. Only the claimer renews or releases.
- `number` (#12) counts up per list (`one_task_per_number`); `task_new` retries if two adds race for the same number. Dependencies stay within the list and can't form a cycle (`waiting_on` walks the dependents).
- Every change bumps the list's `version` and publishes `doc.updated` (kind `list`). The page that made the change gets `HX-Trigger: tether:tasks-changed`; both make tasks.js re-fetch `#tasks` with the page's own `?show=`/`?label=`, and the open task pane if you aren't typing in it.
- Agents can't use lists yet (no agent API). Claims, leases and the event log are there so they can.

## Conversation tabs

- `chat.tabs`. A `Tab` is a canvas or drawing of the conversation, a link (URL, name, emoji) or a folder; `folder` nests items one level deep, and `position` orders siblings. A document can be a tab once per conversation, and deleting it deletes its tabs. This replaced a fixed Canvas tab (one canvas per conversation) and a Drawings tab: migration 0013 turned those into tabs.
- Members of the conversation change tabs (not while archived); its readers see them. Pinning from the Files tab only accepts the conversation's own documents.
- The bar is `chat/conversation_header.html#tabs`, highlighting `tab` ("messages", "files" or a Tab's `key`; a document inside a folder highlights the folder, `active_tab_key`). Every change calls `chat.tabs.changed`, which publishes `tabs.changed`; `events_view` forwards it as a `tabs` SSE event to readers of the conversation, and the page re-fetches `tab_bar?active=…`. The page that made the change gets `HX-Trigger: tether:tabs-changed` instead (its own client id is skipped on the stream). Renaming or deleting a document publishes it for every conversation that has it as a tab.

## Invites

- `workspaces.invites`, model `Invite`. The `token` (UUID4) is the secret: in a human's magic link, `/start-onboarding/<token>/`, and as an agent's one-time code. `name` becomes the display name (a human's full name too). Invites are single-use and expire after `Invite.DAYS`; `is_usable` checks all three ways one dies (used, revoked, expired).
- `onboarding` is public (`@login_not_required`). Signed out, it shows the signup form; Log in carries `?next=` back to it. Signed in, Join. Either way `services.accept_invite` locks the invite row (`select_for_update`) so a link can't be used twice at once, then adds the member (or reactivates one who'd been removed) and puts them in #general.
- In templates, don't name a context variable `user`: Django's auth context processor already sets it, to an `AnonymousUser` that's truthy, so `{% if user %}` is always true. The onboarding page uses `signed_in_as`.
- Agents can't redeem codes yet (no agent API). `/agents.md` (`workspaces/agents.md`, served as `text/markdown`) explains what an agent was given and says so; update it when the API lands.
- Who may invite is `INVITE_MEMBERS` (owners and admins).

## Uploads

- `chat.uploads`, model `Upload`. Files are stored with Django's default storage under `MEDIA_ROOT` (`DJANGO_MEDIA_ROOT`), one random folder per file, and **only served by `upload_file`**, which checks access. There is no `MEDIA_URL`; don't add one.
- **Messages:** the composer uploads as soon as a file is picked (`upload_new` with `conversation`), then sends the ids as `upload` with the message. `pending` only accepts the sender's own unsent uploads from that conversation, so ids can't be used to grab someone else's file. A message may have no text when it has files (`MessageForm.body` is optional; the views check). Until sent, only the uploader can fetch an upload.
- **Canvases:** uploads with `canvas` go into the body as Markdown (`![name](url)` or a link). Access follows the canvas.
- **Safety:** only files Pillow reads as PNG, JPEG, GIF or WebP get `width`/`height` and are served inline as images. Everything else is `application/octet-stream`, `Content-Disposition: attachment`, with a `sandbox` CSP and `nosniff`, so uploaded HTML or SVG never runs in Tether's origin. Names are cleaned (`clean_name`): no directories or control characters.
- **Deleting a shared file** (`upload_delete`, `DELETE_UPLOAD`: whoever uploaded it, or admins) removes it from its message; a message left with no text and no files is deleted too (unless it has replies). htmx callers get `HX-Refresh`.
- **Deleting** a message deletes its uploads (a soft-deleted one too), and a `post_delete` signal removes the file and its folder. Cascades (a workspace, a canvas) send the signal per row, so files go too.
- `upload_file` streams the file with an async generator (reads in a thread): a `FileResponse` would be read whole into memory under ASGI, because Django consumes sync iterators with `sync_to_async(list)`.
- Size limit: `MAX_UPLOAD_BYTES` (`DJANGO_MAX_UPLOAD_MB`, default 25), checked by the view and, before sending, by uploads.js. Unsent uploads that are never sent stay on disk (see TODOs).

## Live updates (SSE)

- **Flow:** a view that changes a message calls `publish()` (`chat/views.py`). That puts an `Event` (kind, conversation id, message id, origin) on the in-process `chat.live.hub` for the workspace. Each open page holds one SSE connection (`events_view`, `/w/<slug>/events/?open=<cid>&client=<id>`) subscribed to that workspace. The connection renders the event **for its own viewer** (timezone, own-message actions) and sends it as an `oob` event: HTML with `hx-swap-oob` targets.
- **Thread replies** go to pages with that conversation open: an out-of-band append to `#thread-replies-<parent>` and a replacement of `#thread-summary-<parent>` and `#thread-count-<parent>`. The server doesn't track which pane each page has open. The client drops parts whose target isn't on the page (next point).
- **What a viewer gets:** for the open conversation, appended, replaced or deleted messages. For another channel they're in, the sidebar item re-rendered as unread. For a DM they're in, both DM lists re-rendered (`render_dm_lists`: the whole Home sidebar `#sidebar-nav`, since a DM can sit in a custom section, and the DMs tab's `#dm-panel-list`; only one is on the page), because they re-sort by activity and the DM may be new to them. The DMs tab also previews the last message, so a new message in the open DM re-renders `#dm-panel-list` too, and the sender's own POST response carries it when they're on the DMs tab. Everything else gets nothing, and `chat.access.can_read` gates all of it. Any new event kind (thread replies, reactions) must check access the same way, because the hub broadcasts to the whole workspace.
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
