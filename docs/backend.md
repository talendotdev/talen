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
- `role` is `owner` or `member`. The creator of a workspace is its owner. Nothing checks roles yet. Invites will be the first feature to check them.
- **`@workspace_view`** (`workspaces/access.py`) is for views routed as `/w/<slug:slug>/…`. It swallows the `slug` argument and sets `request.workspace` and `request.member`. It raises 404 for non-members, so workspace slugs don't leak, and it remembers the workspace in the session so `/` can reopen it.
- Workspace slugs are derived from the name and made unique with `-2`, `-3`, … suffixes (`Workspace.unique_slug`).

## Conversations and messages

- **URLs use `Conversation.public_id`, never the database id.** It's Slack-style: `C` for channels or `D` for DMs, then 10 random characters from `0-9A-Z` (`chat/ids.py`), set on first `save()`. Routes take it as `<cid:conversation_id>`. That converter only matches IDs, so `/w/<slug>/<cid>/` doesn't shadow other workspace paths like `channels/new/`. `bulk_create` skips `save()`, so set `public_id` yourself when bulk-creating conversations. Session state and foreign keys still use the integer id.
- `Conversation` is a channel or a DM. Channel names are unique per workspace (database constraint) and normalised by `chat.forms.ChannelForm`: lowercase, spaces become hyphens.
- **Access:** any workspace member can read any channel, but only channel members can post. Non-members see a "Join channel" bar. DMs return 404 to everyone except their participants. `chat.views.get_conversation` enforces this and sets `conversation.is_member`.
- **#general:** every workspace has one, and every member must be in it. Call `chat.services.join_default_channels(member)` whenever a member is added (`create_workspace` and `seed` do). Invites must call it too.
- **Paging** is by message id, not time: `id < before` and `-id` ordering, served by the `message_page_idx` index. `load_page` fetches one extra row, so it knows whether older messages exist and can decorate the first message on the page relative to the one before it.
- **Thread replies** (`parent` set) never appear in a conversation's main list. Always filter `parent=None` for it.
- `Message.created_at` is `auto_now_add`, so set a different timestamp with `.update()` after creating (`seed` does this).

## Tests

- Tests live in each app's `tests.py`. Use `TestCase` with `async def test_…` methods and `self.async_client`. `await self.async_client.aforce_login(user)` logs in.
- `setUpTestData` is sync: create fixtures with the sync ORM there.
- `AsyncClient` takes request headers as `headers={"HX-Request": "true"}`. Unlike the sync client, `HTTP_*` keyword arguments are **not** turned into headers, so they're silently ignored.
- The debug toolbar is off in tests. django-browser-reload stays installed, because `DEBUG` is read from the environment before the test runner forces it off.
- `seed` refuses to run unless `DEBUG` is on, because it creates users with a known password. Tests use `@override_settings(DEBUG=True)`.
