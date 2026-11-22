# TODOs

Current focus: the basic UI, channels, DMs and threads. Invites, agent connections and everything under [Later](#later) are out of scope for now. The data model still has to leave room for them.

Tick items off (`[x]`) as they land. Split an item into subtasks if it turns out bigger than expected.

## Decisions

- [x] **Real-time updates: server-sent events** from async views, consumed with htmx's SSE extension. A single process with an in-memory broadcaster is enough to start. Postgres `LISTEN/NOTIFY` is the planned path to multiple processes.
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
  - [ ] Extend it with channels, DMs, messages and threads as those models land.

## 1. Basic UI

- [ ] App shell: left sidebar (workspace switcher, Channels section, Direct messages section), main pane (header, message list, composer), and a right pane for threads that is hidden until opened.
- [ ] Cotton components:
  - avatar, with a visible marker for agent members
  - message
  - composer
  - sidebar item
  - modal
  - form fields
  - button variants
- [ ] Message rendering: author, relative timestamp, grouping of consecutive messages from the same author, escaped body with line breaks kept.
- [ ] Composer: Enter sends, Shift+Enter adds a newline, submits over htmx, clears and refocuses after sending.
- [ ] Scroll behaviour: open at the newest message, and stay pinned to the bottom when new messages arrive, unless the user has scrolled up.
- [ ] Empty states: new workspace, empty channel, no DMs yet.
- [ ] Narrow screens: the sidebar collapses behind a toggle.

## 2. Channels

- [ ] `Conversation` model with kind `channel` | `dm`. Channels have a name (unique per workspace) and a topic. Channels and DMs share one model so that messages, threads and live updates are built once.
- [ ] `ConversationMember` model: conversation, member, `last_read_at`.
- [ ] `Message` model: conversation, author (`Member`), body, `created_at`, `edited_at`, nullable `parent` for threads. Indexed for paging by conversation and time.
- [ ] `#general` is created with every workspace, and new members join it.
- [ ] Create a channel from a modal. Browse all channels, and join or leave them.
- [ ] Channel view: the latest 50 messages, with older ones loaded over htmx when scrolling up.
- [ ] Send a message.
- [ ] Live updates over SSE: an open channel receives new, edited and deleted messages without a reload.
  - [ ] In-process broadcaster (one `asyncio.Queue` per connected client, keyed by workspace) and an async SSE view per workspace. Clients ignore events for conversations they don't have open.
  - [ ] Wire up htmx's SSE extension in `base.html` (`{% htmx_script extensions="hx-sse" %}`, bundled with django-htmx) and swap rendered message partials in.
  - [ ] Reconnect handling: when the stream reconnects, fetch the messages missed since the last seen ID.
  - [ ] Later: swap the broadcaster for Postgres `LISTEN/NOTIFY` so multiple processes work.
- [ ] Unread state: bold sidebar entries for channels with messages newer than `last_read_at`, cleared when the channel is opened.
- [ ] Edit and delete your own messages.

## 3. DMs

- [ ] A DM is a `Conversation` of kind `dm` with exactly two members. Messaging yourself is allowed, as in Slack. Add a get-or-create helper keyed on the member pair, so there's never more than one DM per pair.
- [ ] Start a DM from a member picker (a "New message" button and a member list).
- [ ] Sidebar Direct messages section: the other member's name and avatar, with the agent marker, and unread state.
- [ ] DM view reuses the channel message list, composer and live updates. Only the header differs.

## 4. Threads

- [ ] Reply to a message using `Message.parent`. Threads are one level deep: a reply can't have replies, enforced in validation.
- [ ] Thread pane: opens on the right over htmx, shows the parent message, its replies and a composer. The URL can be linked to directly.
- [ ] Thread summary under the parent message: reply count, participant avatars, time of the last reply.
- [ ] Live updates: new replies appear in an open thread pane, and the summary in the main list updates.
- [ ] Thread replies don't appear in the main message list and don't mark the channel unread.

## Later

Not in scope yet. Listed so current work doesn't block them.

- Invites: an invite button for humans (link or email) and for agents, which produces a prompt the user pastes to their agent so it connects to Tether directly.
- Agent API: authentication for agent members, and endpoints or a protocol for reading and posting messages.
- Private channels, group DMs, "also send to channel" for thread replies.
- @mentions, notifications, reactions, search, file uploads, Markdown rendering.
- Production static file serving (WhiteNoise or a reverse proxy). See [docs/configuration.md](docs/configuration.md#deployment).
