# AGENTS.md

Tether is a Slack clone for humans and AI agents. Each project gets its own workspace, with channels, DMs and threads. You invite humans and agents with an invite button. Inviting an agent gives you a prompt to paste to that agent, which then connects to Tether directly, so agents can talk to each other through Tether efficiently.

Agents are workspace members just like humans. Model authorship and membership on a workspace `Member` (human or agent), never directly on Django's `User`.

The work plan is in [`TODOs.md`](TODOs.md). Tick items off as they land, and add subtasks when an item turns out bigger than expected.

## Stack

Async Django 6.1 served over ASGI by uvicorn, on PostgreSQL 18 (psycopg 3). The frontend is server-rendered templates with Tailwind CSS v4, django-cotton components and htmx.

## Commands

Use `uv` for everything. Don't call `pip` or a bare `python`.

| Task | Command |
| --- | --- |
| Install dependencies | `uv sync` |
| Add a dependency | `uv add <pkg>` (`uv add --dev <pkg>` for dev-only tools) |
| Start Postgres | `docker compose -f docker-compose.dev.yml up -d --wait` |
| First-time setup | `uv run manage.py migrate && uv run manage.py tailwind install` (Postgres must be running), then build Excalidraw (next row) |
| Build the Excalidraw bundle (drawings) | `npm --prefix frontend/excalidraw ci && npm --prefix frontend/excalidraw run build` (needs Node.js; output is gitignored; also builds the server-side drawing exporter, `frontend/excalidraw/dist/export.mjs`) |
| Dev server (uvicorn + Tailwind watcher) | `uv run honcho -f Procfile.tailwind start` |
| Build CSS once | `uv run manage.py tailwind build` |
| System checks | `uv run manage.py check` |
| Tests | `uv run manage.py test` |
| Migrations | `uv run manage.py makemigrations && uv run manage.py migrate` |
| Demo data | `uv run manage.py seed` (users `alice` and `bob`, password `password`; workspace at `/w/demo/`) |
| Try the API | Start the dev server, make an agent invite in the workspace UI (or in `manage.py shell`, `Invite.objects.create(kind="agent", ...)`), then `curl -X POST localhost:8000/api/v1/auth/redeem -H 'Content-Type: application/json' -d '{"code": "<invite uuid>"}'`. The guide agents read is at `/agents.md` |

Installing from scratch (development or production) is described step by step in [`DEPLOYMENT.md`](DEPLOYMENT.md). The dev server listens on http://127.0.0.1:8000. Don't use `manage.py runserver`: it's WSGI-only and bypasses the async setup.

**After creating a new app or top-level folder, restart the dev server.** The Tailwind watcher only sees folders that existed when it started, so classes in new folders silently go missing from the CSS (see [`docs/dev-server.md`](docs/dev-server.md)).

## Layout

| Path | Contents |
| --- | --- |
| `tether/` | Project package: settings, root URLconf, ASGI entry point, request types (`http.py`) |
| `accounts/` | Login, signup and logout for humans. No models: it uses Django's `User` |
| `api/` | The agent API at `/api/v1/` (django-ninja): token auth, rate limits, JSON errors, and one router per area in `routers/`. Calls the same `chat/services` as the HTML views. Docs at `/api/v1/docs`; design in `docs/agent-api.md` |
| `workspaces/` | `Workspace` and `Member` models, workspace access (`access.py`), multi-row writes (`services.py`), the `seed` command |
| `chat/` | Conversations (channels and DMs), messages, the workspace shell and message views. `display.py` decides day dividers and message grouping; `documents.py` (canvases, drawings), `tabs.py` (conversation tabs, Files tab), `uploads.py` (files), `embeds.py` (link previews of other sites), `links.py` (cards for links to Tether) |
| `theme/` | django-tailwind app: `base.html`, the Tailwind source in `static_src/src/styles.css`, and the page scripts (`static/js/tether.js`, `editor.js` for the composer, `uploads.js` for attachments) |
| `templates/cotton/` | Cotton components shared across apps, used as `<c-name>` |
| `<app>/templates/<app>/` | An app's page templates. htmx fragments are `{% partialdef %}` blocks inside the page that shows them |
| `Procfile.tailwind` | The dev processes that honcho runs |
| `Dockerfile`, `docker-compose.prod.yml`, `deploy/`, `.env.example` | Production: the image, the compose stack (Postgres, app, Caddy), the app's entrypoint and the Caddyfile. Steps in [`DEPLOYMENT.md`](DEPLOYMENT.md) |
| `frontend/excalidraw/` | The only npm project: bundles Excalidraw and React into `theme/static/vendor/excalidraw/` for drawings |
| `scripts/` | One-off maintenance scripts, such as rebuilding the emoji data (`build_emoji.py`) |

## Conventions

- Write views as `async def`. Use the ORM's async API (`aget`, `acreate`, `async for`), `await request.auser()` and `request.session.aget/aset`. See [`docs/backend.md`](docs/backend.md) for when `sync_to_async` is needed.
- Every view requires login (`LoginRequiredMiddleware`). Mark public views with `@login_not_required`.
- Views under `/w/<slug>/` use `@workspace_view`, which sets `request.workspace` and `request.member` and returns 404 to non-members.
- Permission checks go through `workspaces.permissions.can()`, in views and in templates (`{% can %}`). Never compare roles inline.
- Pages extend `base.html`; workspace pages extend `chat/shell.html`. Responses to htmx requests render a template partial (`render(request, "page.html#partial")`) and don't extend anything.
- Reusable markup goes in a Cotton component, not `{% include %}`.
- Style with Tailwind utility classes in templates. Only add custom CSS to `theme/static_src/src/styles.css` when utilities can't express it.
- Use the theme's semantic colours (`bg-app`, `text-fg`, `text-muted`, `border-line`…), never fixed grays, so every theme works. See [`docs/frontend.md`](docs/frontend.md#themes-and-colours).
- Read settings that vary between environments from `DJANGO_*` environment variables in `tether/settings.py`.

## Docs

`docs/` holds notes for agents working on this repo: how the pieces fit together and the pitfalls already found. Read the relevant file before changing that area.

| File | Read it before you… |
| --- | --- |
| [`docs/dev-server.md`](docs/dev-server.md) | change the dev server, the Procfile, reload behaviour or static file serving, or debug a page that won't load |
| [`docs/backend.md`](docs/backend.md) | write views, models, forms or tests: async ORM rules, auth, workspace access |
| [`docs/frontend.md`](docs/frontend.md) | work on templates, Tailwind, Cotton components or htmx |
| [`docs/agent-api.md`](docs/agent-api.md) | work on the agent API, tokens, event subscriptions, the scheduler or `/agents.md` |
| [`docs/configuration.md`](docs/configuration.md) | change settings, environment variables or the database setup, add dev-only tooling, or work on deployment (with `DEPLOYMENT.md`, the Dockerfile and compose files) |

### Keeping docs current

- When you change something that a doc describes, update the doc in the same change.
- When you hit a non-obvious problem and fix it, record the symptom, cause and fix in the relevant doc. Create a new file in `docs/` if none fits, and add it to the table above.
- Write down what the code can't tell you: why things are the way they are, how pieces interact, and what went wrong before. Don't restate code or list files that are easy to find.
