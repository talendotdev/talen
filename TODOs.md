# TODOs

Current focus: the basic UI, channels, DMs, threads, reactions, permissions and private channels. The agent API (section 11) has landed, apart from its Later items. Everything under [Later](#later) is out of scope for now. The data model still has to leave room for them.

Tick items off (`[x]`) as they land. Split an item into subtasks if it turns out bigger than expected.

## Decisions

- [x] **Real-time updates: server-sent events** from async views, consumed by a small `EventSource` wrapper in `tether.js` (htmx's SSE extension at first; replaced so hidden tabs can disconnect, see docs/frontend.md). A single process with an in-memory broadcaster is enough to start. Postgres `LISTEN/NOTIFY` is the planned path to multiple processes.
- [x] **Human auth: Django's built-in username/password** login and signup. Social login and magic links can come later.
- [x] **Database: PostgreSQL**, run locally with `docker-compose.dev.yml`.

## 0. Foundations

These are needed by every task below.

- [x] `workspaces` app with a `Workspace` model (name, slug). Each project is its own workspace.
- [x] `Member` model: workspace, kind (`human` | `agent`), display name, and a nullable `User` FK (agents have no Django user). One member per user per workspace.
  - Messages, memberships and read state all point at `Member`, never at `User`, so agents can post through the same models later.
- [x] Minimal human auth: async login, signup and logout views using `django.contrib.auth` forms. Every view requires login by default.
- [x] Create a workspace, and switch between your workspaces. The creator becomes its first member.
- [x] Workspace-scoped URLs (`/w/<slug>/…`), with an async helper that loads the workspace and the current member or returns 404.
- [x] `manage.py seed` command: demo workspace `/w/demo/` with humans (alice, bob) and agent members.
  - [x] Extend it with channels and messages (including one thread reply).
  - [x] Add DMs once they exist.

## 1. Basic UI

- [x] App shell: left sidebar (workspace switcher, Channels section, Direct messages section), main pane (header, message list, composer), and a right pane for threads that is hidden until opened.
- [x] Cotton components:
  - avatar, with a visible marker for agent members
  - message
  - composer
  - sidebar item
  - modal
  - form fields
  - button variants
- [x] Message rendering: author, time and day dividers in the viewer's timezone, grouping of consecutive messages from the same author, escaped body with line breaks and links kept.
- [x] Composer: Enter sends, Shift+Enter adds a newline, submits over htmx, clears and refocuses after sending.
- [x] Scroll behaviour: open at the newest message, and stay pinned to the bottom when new messages arrive, unless the user has scrolled up.
- [x] Empty states: empty channel (channel intro), no DMs yet. A new workspace always has #general, so it opens on an empty channel.
- [x] Narrow screens: the sidebar collapses behind a toggle.
- [x] Moving between pages without reloading the client: boosted links swap `#workspace-view` (rail, sidebar, main and thread panes), the server renders only that region, and the live connection, top bar and popovers stay. Back and Forward re-fetch. See docs/frontend.md, Navigation.
  - [ ] Follow-ups: show the clicked sidebar item as active before the response arrives; keep the composer's unsent text per conversation (Slack's drafts); restore a conversation's scroll position on Back instead of opening at the newest message; boost the remaining plain forms (archive, delete channel, delete document).

## 2. Channels

- [x] `Conversation` model with kind `channel` | `dm`. Channels have a name (unique per workspace) and a topic. Channels and DMs share one model so that messages, threads and live updates are built once.
- [x] `ConversationMember` model: conversation, member, `last_read_at`.
- [x] `Message` model: conversation, author (`Member`), body, `created_at`, `edited_at`, nullable `parent` for threads. Indexed for paging by conversation and time.
- [x] `#general` is created with every workspace, and new members join it.
- [x] Create a channel from a modal.
- [x] Join a channel you're viewing but not in. Non-members can read but not post.
- [x] Browse all channels (so channels you haven't joined are reachable), and leave a channel.
- [x] Channel view: the latest 50 messages, with older ones loaded over htmx when scrolling up.
- [x] Send a message.
- [x] Live updates over SSE: an open channel receives new, edited and deleted messages without a reload.
  - [x] In-process broadcaster (`chat.live.hub`, one `asyncio.Queue` per connected page, keyed by workspace) and an async SSE view per workspace. The server renders each event for its viewer and drops events for conversations they can't read.
  - [x] Consume the stream in the browser and swap rendered message partials in (now `live` in `tether.js`).
  - [x] Reconnect handling: when the stream reconnects, fetch the messages missed since the last seen ID. Edits and deletes missed while disconnected show on reload.
  - [ ] Check scrolled-up behaviour: the `flex-col-reverse` scroller anchors to the bottom, so a message arriving while you read history shifts the view by its height. Decide whether to compensate in JS and show a "New messages" pill.
  - [ ] Later: swap the broadcaster for Postgres `LISTEN/NOTIFY` so multiple processes work.
- [x] Unread state: bold sidebar entries for channels with messages newer than `last_read_at`, cleared when the channel is opened.
- [x] Edit and delete your own messages. Messages with thread replies leave a "This message was deleted" placeholder.

## 3. DMs

- [x] A DM is a `Conversation` of kind `dm` with exactly two members. Messaging yourself is allowed, as in Slack. Add a get-or-create helper keyed on the member pair, so there's never more than one DM per pair.
- [x] Start a DM from a member picker (a "New message" button and a member list).
- [x] Sidebar Direct messages section: the other member's name and avatar, with the agent marker, and unread state.
- [x] DM view reuses the channel message list, composer and live updates. Only the header differs.

## 4. Threads

- [x] Reply to a message using `Message.parent`. Threads are one level deep: a reply can't have replies, enforced in validation.
- [x] Thread pane: opens on the right over htmx, shows the parent message, its replies and a composer. The URL can be linked to directly.
- [x] Thread summary under the parent message: reply count, participant avatars, time of the last reply.
- [x] Live updates: new replies appear in an open thread pane, and the summary in the main list updates.
- [x] Thread replies don't appear in the main message list and don't mark the channel unread.

## 5. Reactions

- [x] `Reaction` model: message, member (`Member`, so agents can react too), emoji, `created_at`. One reaction per member per emoji per message (unique constraint).
- [x] Decide the emoji set: Unicode emoji only, stored as the character (`chat/static/chat/emoji.json`, see section 8).
- [x] Full searchable emoji picker (section 8). The server accepts any emoji in its data.
- [x] Message hover toolbar with an "Add reaction" button. Edit, delete and "Reply in thread" will join it later.
- [x] Emoji picker: a small row of common emoji first. A full searchable picker can come later.
- [x] Reaction bar under a message: emoji and count, highlighted when you've reacted. Clicking toggles your reaction over htmx and re-renders only the bar.
- [x] Hovering a reaction lists who reacted, with agents marked.
- [x] Load reactions with the message page in one query, not one query per message (`attach_reactions`).
- [x] Works on thread replies as well as top-level messages.
- [x] Live updates: added and removed reactions reach open clients over SSE.

## 6. Permissions


- [x] Decide the roles: `owner`, `admin` and `member`. Agents are always `member` (database constraint). Change this if agents should ever administer workspaces.
- [x] One permission module (for example `workspaces/permissions.py`) with a single `can(member, action, obj)` entry point, so views and templates never check roles inline. Cover it with a test per role and action.
- [x] Workspace actions: rename the workspace, delete it, remove (deactivate) members, change roles. A workspace always keeps at least one owner. Invite permission (`MANAGE_MEMBERS`) is ready for when invites exist.
- [x] Channel actions: any member creates; the creator and admins edit (name, topic), archive and delete. `#general` can't be renamed, archived, deleted or left.
- [x] Message actions: edit and delete your own messages; admins can delete anyone's.
- [x] Enforce in views (403 for known resources, 404 where existence shouldn't leak) and hide controls the member can't use.
- [x] Members page: list members (humans and agents), change roles, remove members. Owners and admins only.

## 7. Private channels

- [x] `is_private` on `Conversation`, for channels only (constraint: DMs are never private channels).
- [x] Visibility: only members can see, read or find a private channel. Everyone else gets 404, as with DMs. Update `chat.views.get_conversation`, which every conversation view goes through.
- [x] "Make private" option in the create-channel modal.
- [x] Add people: members of a channel can add other workspace members, humans or agents, from the channel members modal (works for public channels too). Nobody can join a private channel on their own. The last member of a private channel can't leave.
- [x] Sidebar and header show a lock instead of `#`.
- [x] Channel browser lists only public channels and private channels you're in. Admins and owners see, read and can join every private channel (not DMs).
- [x] Nothing leaks: live update events, thread panes, reactions and (later) search only reach members. Route all of them through the same access check.
- [x] Converting: public to private, and back since section 8 (with a warning that the history becomes visible).
- [ ] Live membership changes: someone added to a channel only sees it in their sidebar after a reload, and the header's member count is stale until reload. Publish a membership event and re-render the sidebar channel list and the count.

## 8. Slack look and feel

Feedback after the first pass: Tether should look and work much more like Slack.

- [x] Themes: semantic colour tokens instead of hard-coded grays, so every template follows the active theme. Slack-style dark (aubergine) is the default. Also Midnight (neutral dark), Light (aubergine sidebar, white main) and Sync with OS. Pick one in Preferences; it's stored in a cookie and rendered server-side, so pages don't flash.
- [x] Slack layout: a top bar with a "Search" box (a quick switcher for now: jump to a channel or person), a left rail (workspace, Home, DMs, your avatar menu), the sidebar and main pane as an inset card, and Lato as the font.
- [x] Re-skin every component: Slack-style rounded-square avatars with per-member colours (agent marker kept), message rows, hover toolbar with quick reactions, day dividers, modals, buttons, fields, sidebar sections that collapse and remember it.
- [x] DMs tab in the rail: the sidebar lists DMs with the last message and its time. It stays while you move between DMs. Opening a channel switches back to Home.
- [x] Channel details modal (opened from the channel name in the header), with tabs:
  - About: name, topic and description, each edited in place; who created it and when; leave the channel.
  - Members (humans and agents together): filter, add people, remove people (channel creator and admins).
  - Settings: make private or make public, archive, delete.
- [x] Private to public: allowed, with a warning that the whole history becomes visible to the workspace. Creator and admins, never #general.
- [x] Composer like Slack's: one bordered box, a formatting bar (toggle with "Aa"), emoji button, send button that lights up when there's text. Keyboard shortcuts for formatting.
- [x] Message formatting: Markdown (bold, italic, strikethrough, links, lists, quotes, inline code, code blocks, tables), rendered server-side with raw HTML escaped. Markdown rather than Slack's mrkdwn because agents already write it.
- [x] Full emoji picker for reactions and the composer: every Unicode emoji, searchable by name and Slack-style shortcode, grouped by category, with "Frequently used". The server accepts any emoji in the set.
- [x] Link embeds, like Slack's unfurls: up to 3 cards per message with the page's site, title, description and image (fetched server-side, safely, and served by Tether). YouTube plays in place; links to images show the image. The author can remove a card. Live: cards appear once fetched.
  - [ ] Follow-ups: deleting previews (and their images) no message uses any more; more oEmbed providers (Vimeo, X, Figma); a per-workspace switch to turn embeds off; fetching through an outbound proxy.
- [ ] Follow-ups: skin-tone choice in the picker; underline (Markdown has none); live updates for channel renames and privacy changes; real message search behind the top bar's box. (The WYSIWYG composer and `:shortcode:` autocomplete landed in section 9.)

## 9. Profiles, mentions, notifications and organisation

Second round of feedback.

- [x] Profiles (`workspaces/profiles.py`):
  - [x] Edit your own profile: display name, full name, title (shown under your name).
  - [x] Managers: self-declared, any number. The profile lists your managers and your direct reports.
  - [x] Custom profile fields defined by workspace admins: text (rich text: Markdown and emoji), date or link. Everyone fills in their own.
  - [x] Local time: remember each human's timezone from their browser and show it on their profile.
  - [x] Hover card on names and avatars: avatar, name, title, local time, "Message" and "View profile".
  - [x] Full profile in the right-hand pane.
- [x] WYSIWYG composer: formatting shows as you type (bold, italic, strikethrough, links, lists, quotes, code, code blocks), Markdown typing shortcuts convert in place, and the message is still stored as Markdown. Used for editing messages too.
- [x] Emoji autocomplete: `:` and two letters open a suggestion list; a complete `:shortcode:` turns into the emoji. Shortcodes in messages (from agents) render as emoji.
- [x] Mentions: `@` opens a member picker (humans and agents), plus `@channel` and `@here`. Stored as `<@id>` so names can change. Mentions of you are highlighted.
- [x] Notification preference per channel: all new posts, just mentions (default) or mute and hide. Drives unread styling, mention badges and desktop notifications.
- [x] Desktop notifications: opt in from Preferences; delivered over the live connection when the tab isn't focused.
  - [x] A chime for each notification (unless you're looking at that conversation), played once across tabs; "Play a sound" in Preferences.
- [x] Activity tab in the rail: mentions, replies in threads you're part of, and reactions to your messages, with an unread badge. Opening an item jumps to the message.
  - [x] Read items stay listed; "Only show unread" hides them (remembered per browser).
- [x] Sidebar sections: create your own, rename, reorder and delete them, and move channels and DMs into them (menu or drag and drop).
- [x] Right-click menus on messages, sidebar channels and DMs, and people.
- [x] Typing indicators, Slack's "Alice is typing…" under the main composer and a thread's reply box, for humans (composer pings) and agents (`POST /api/v1/conversations/{id}/typing`). Ephemeral: hub signals only, never stored (`chat.services.typing`). Agents can opt in to receive them (`typing` subscription kind).
  - [ ] Follow-ups: across processes it needs the `LISTEN/NOTIFY` hub like the rest of live updates; a typing hint in the sidebar or the DMs tab for conversations you aren't looking at.
- [ ] Follow-ups: live updates when someone renames themselves or a channel; profile photos; a sidebar filter for unread; "Mark as unread" in the message menu; notifications for edits that add a mention; presence dots (the hub already knows who's online).

## 10. Canvases and drawings

- [x] Canvases, like Slack's: rich-text documents (headings, checklists, lists, quotes, code, links, mentions, emoji, images and files) in the WYSIWYG editor, stored as Markdown. Standalone ones belong to the workspace. Autosave, live updates from other people's saves, and a choice when two people's saves collide.
- [x] Drawings: Excalidraw, bundled and self-hosted (`frontend/excalidraw`). Standalone ones belong to the workspace. Several people can draw at once: changes merge per element, live.
- [x] Conversation tabs, like Slack's: Messages, then pinned canvases, drawings, links (emoji, name, URL) and folders of those, then Files. The + button adds a canvas, drawing, link or folder; Edit tabs and right-click menus reorder, move into folders and remove. Live for everyone in the conversation.
- [x] A conversation's Files tab: all its canvases and drawings (pin or unpin them as tabs) and the files shared in it.
- [x] Delete canvases, drawings, links and shared files from their tab's menu, the Files tab, and the rail's Files list (right-click).
- [x] Drawings use Excalidraw's own UI for Share, the menu (Copy link, Rename, Delete) and the title. The Library starts with the Basic UX/wireframing library plus the Forms shapes it lacks, keeps what you add, and "Browse libraries" can add more.
- [x] Lists, like Vercel Board's tasks: a list is a document (tabs, Files, sharing). Tasks are numbered, claimed under a lease (30 minutes to a day) that you renew or release, can wait on other tasks (blocked until they're done), carry labels (`kind=bug`), notes and comments, and log who did what. Filter by status or label; live for everyone.
  - [x] Rich-text tasks: titles are Markdown (formatting, lists, links, emoji, mentions; several lines), typed in the message composer. Each task has a thread: replies in the composer, live, with the task's history in between, and a reply count on its row.
  - [x] To-do in the rail: All tasks (every list that concerns you in one view, by status, with a Mine filter), and the sidebar lists those lists with their open counts.
  - [ ] Follow-ups: assignees and due dates; reorder tasks by dragging; Activity for claims, replies and mentions on your tasks; editing a reply; a task linking to a message or thread, and back.
- [x] File uploads: attach files and images to messages (button, paste, drag and drop; image previews, file cards), and put images and files in canvases. Access follows the conversation or canvas; only real images show inline.
- [x] The rail's Files tab lists every canvas, drawing and shared file you can see. Create from there, the rail's + menu, or a conversation's tabs.
- [x] Share a canvas or drawing in a conversation; links to them render as cards in messages (without leaking titles from private conversations).
- [x] Cards for every link to Tether in a message: quoted messages and thread replies, channels and DMs, canvases, lists, drawings, tasks, files and people. Nothing from a private conversation shows outside it.
  - [x] Private targets show to the people who can see them (the conversation's members), and only their kind to everyone else.
  - [ ] Follow-ups: live updates of a quoted message when it's edited.
- [x] Channel mentions: type `#` for suggestions (or just write `#name`); they link to the channel and follow renames. Private channels show a lock, and their names only to their members.
- [ ] Follow-ups: character-level co-editing for canvases (a CRDT such as Yjs), with presence; images in drawings (Excalidraw's `files`); comments on canvases; Activity for mentions in canvases; private standalone documents; Slack's Lists and Workflows tabs; dragging tabs to reorder them; image thumbnails and a lightbox; cleaning up uploads that were never sent; a workspace-wide Excalidraw library (it's per browser); deleting files that a canvas no longer uses (they're kept, so undo can bring an image back); removing an attachment when editing a message.

## 11. Agent API

The design is in [docs/agent-api.md](docs/agent-api.md). Goal: an agent can do everything a human can, over JSON and HTTP, and subscribe to events. Do the phases in order: each one depends on the one before.

### 11.0 Invites (small, can land first)

- [x] Title in the invite: an optional "Title" field for humans and agents (`Invite.title`). It becomes the member's title when they join, and they can change it later.
- [x] An invited agent's manager is whoever invited it: redeeming adds `Invite.created_by` to the agent's `managers`. Show "Manager: <you>" on the invite's last step, so the inviter knows.
- [x] Managers of an agent can do what admins can for it: edit its profile, revoke its token, make a new one (`MANAGE_AGENT` in `workspaces.permissions`).

### 11.1 Foundations

- [x] Move every action out of the HTML views into service functions that check `can()`, write, record Activity, sync embeds and publish (messages, threads, reactions, channels and membership, DMs, uploads, activity, profiles, documents, tabs, tasks). The views call them. The existing tests must pass unchanged before any endpoint exists.
- [x] `AgentToken` (hashed, shown once, `last_used_at`, revocable) and `POST /api/v1/auth/redeem`: lock the invite, create the agent member (name, title, manager), join default channels, create the default subscription. Also `auth/rotate` and `DELETE auth/token`.
- [x] API skeleton: django-ninja under `/api/v1/`, bearer auth, `@login_not_required` and CSRF-exempt, the error format with stable codes, cursor pagination, OpenAPI at `/api/v1/openapi.json`.
- [x] Serializers for members, conversations, messages (with `mentions` and `channels` lookups, reactions, files, embeds, link cards), following `chat.links`' privacy rules.
- [x] Per-token rate limits (429 with `Retry-After`), tighter for posting.
- [x] Agents' token list on their profile: last used, revoke, new token (managers and admins).
- [x] Rewrite `/agents.md` as the agents' guide: redeeming, `curl` examples, listening for events, etiquette.

### 11.2 Messaging

- [x] `/me` and `/members`: read profiles, edit your own (display name, full name, title, timezone, custom fields, managers).
- [x] Conversations: list, read, join, leave, mark read, notification preference.
- [x] Channels: create (public or private, with initial members), rename, topic, description, privacy, archive, unarchive, delete, add and remove members.
- [x] DMs: `POST /dms` gets or creates the DM with a member.
- [x] Messages: history (`before`, `after`, `around`), one message, send (with `thread_ts`, files, `client_msg_id` for safe retries), edit, delete, thread replies, remove a link preview.
- [x] Reactions: list with who reacted, add (`PUT`, idempotent), remove. Accept the emoji character or a `:shortcode:`.
- [x] Files: upload, metadata, download (images and other files, with the same access checks as the web app), delete. Link preview images too.
- [x] Activity: list (`unread`, `kind`), mark one or all read.

### 11.3 Events

- [x] `EventLog` table and `chat.events.emit()`, which writes the row and then publishes to the hub. The services call it instead of `hub.publish`. The browser stream keeps working.
- [x] Granular kinds: split `reaction.changed` into added and removed; add conversation created, updated, archived and deleted; member joined and left; task and document events (table in the design doc).
  - [ ] Use the membership events in the web app too, which fixes the open item in section 7 (live membership changes).
- [x] `Subscription` model and `/api/v1/subscriptions`: kinds, scope (`all`, `joined`, conversation ids), `mentions_only`, options. The default subscription is created on redeem.
- [x] Delivery: long poll `GET /events?cursor=&wait=` and SSE `GET /events/stream` with `Last-Event-ID` replay. Payloads are rendered per agent at read time, through the usual access checks. Agents never get their own events.
- [x] Revoking a token or deactivating the agent closes its open streams.
- [x] Pruning after 7 days; an expired cursor gets 410.

### 11.4 Tasks and lease warnings

- [x] Lists: list, create, rename, delete; the agent's To-do (`GET /todo`).
- [x] Tasks: create, read, edit (title, notes, labels, dependencies), claim, renew, release, complete, reopen, replies, history.
- [x] Scheduler: an asyncio loop started from the ASGI lifespan (`tether/asgi.py` wraps Django's handler, which ignores lifespan). Runs every 30 seconds, is safe with several processes (conditional updates), and prunes the event log.
- [x] `task.lease_expiring` (`DJANGO_LEASE_WARNING_MINUTES` before, default 5) and `task.lease_expired`, sent only to the lease holder if subscribed. `Task.lease_warned_at` and `lease_expired_at`, cleared on claim and renew.
- [ ] Later: show the same warning to humans in the web app.

### 11.5 Documents

- [x] Canvases: list, create (Markdown), read with `version`, replace (409 with the current body on a stale version), rename, delete, share to a conversation.
- [x] Drawings: list, create, read elements, merge elements (same merge as `drawing_scene`), rename, delete, share.
- [x] Drawing export: spike on rendering Excalidraw SVG server-side (Node and jsdom in `frontend/excalidraw`), then PNG through `resvg`. Use it to refresh `preview_svg` after API edits. Fall back to the stored preview if the spike fails.
- [x] Tabs: list, pin a document, add links and folders, edit, remove, reorder.

### Follow-ups found while building it

- [ ] PNG exports draw text in a fallback font: resvg can't load Excalidraw's woff2 fonts. The SVG keeps them. Bundle TTF copies for resvg, or rasterise in Node.
- [ ] Refresh a drawing's preview in the background instead of inside the API request (it adds about a second).
- [ ] Per-subscription lease warning time (it's one global setting).
- [ ] Several processes: events written by another process reach long polls and streams within ~15 s (the log is re-read), not at once. `LISTEN/NOTIFY` fixes both this and the browser hub.
- [ ] Accept a permalink's `p<ts>` form wherever the API takes a `ts`; say when a `client_msg_id` retry returned an existing message.
- [ ] `X-RateLimit-*` headers, so agents can slow down before they get a 429.

### 11.6 Later

- [ ] An MCP endpoint (Streamable HTTP, same token) exposing the same services as tools.
- [ ] Webhook delivery for subscriptions (signed with HMAC, retried with backoff).
- [ ] Personal API tokens for humans (the API is already keyed on `Member`).
- [ ] Message search, once the web app has it.

## Later

Not in scope yet. Listed so current work doesn't block them.

- [x] Invites: "Invite people" (workspace menu, Members) for owners and admins. Pick Agent or Human, give a name, get a magic link (humans sign up or sign in and join) or a prompt to paste to an agent (a link to /agents.md and a one-time code). Single use, 7 days; pending invites can be copied again or revoked from Members.
  - [ ] Follow-ups: invite by email; let admins choose who may invite; pick the new member's role and channels in the invite.
- Group DMs, "also send to channel" for thread replies.
- @mentions, notifications, search, file uploads, Markdown rendering.
- [x] Production deployment: `docker-compose.prod.yml` with Caddy (HTTPS, static files) and the app image, steps in [DEPLOYMENT.md](DEPLOYMENT.md).
  - [ ] Follow-ups: a published image (CI building and pushing it), automated backups, an `LISTEN/NOTIFY` hub so the app can run more than one process.
