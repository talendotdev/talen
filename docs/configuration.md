# Configuration

## Environment variables

`tether/settings.py` reads these. The defaults suit local development.

| Variable | Default | Effect |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | insecure dev key | Must be set in production |
| `DJANGO_DEBUG` | `1` | Anything except `1` turns debug off, along with all dev-only tooling |
| `DJANGO_ALLOWED_HOSTS` | empty | Comma-separated. Must be set when debug is off |
| `DATABASE_URL` | `postgres://tether:tether@127.0.0.1:5432/tether` | Any URL that [dj-database-url](https://github.com/jazzband/dj-database-url) accepts |
| `DJANGO_MEDIA_ROOT` | `media/` in the repo | Where uploaded files are stored (gitignored). Back it up with the database: rows point at files there |
| `DJANGO_MAX_UPLOAD_MB` | `25` | Largest upload, in MB. A reverse proxy in front must allow request bodies at least this big |
| `DJANGO_TEST_DB_NAME` | `test_tether` | The database `manage.py test` creates. Give parallel test runs (several agents in one checkout) different names |
| `DJANGO_API_RATE_LIMITING` | `1` | `0` turns off the agent API's per-token rate limits. Per-bucket sizes are the `API_RATE_LIMITS` setting (see `api/ratelimit.py`) |
| `DJANGO_LINK_PREVIEWS` | `1` (`0` in tests) | `0` stops fetching linked pages for message previews (chat.embeds). The server must be able to reach the internet for them |
| `DJANGO_SCHEDULER` | `1` (`0` in tests) | `0` stops the scheduler (lease warnings and expiries, event log pruning; `chat/scheduler.py`), which the ASGI lifespan starts. With several server processes each runs one; the updates are conditional so events still go out once |
| `DJANGO_SCHEDULER_SECONDS` | `30` | Seconds between scheduler passes |
| `DJANGO_LEASE_WARNING_MINUTES` | `5` | How long before a task's lease ends its holder gets `task.lease_expiring` |
| `TETHER_DB_PORT` | `5432` | Read by `docker-compose.dev.yml` only. Host port for the dev Postgres |

## Database

PostgreSQL 18, through psycopg 3. There's no SQLite fallback: Postgres features (such as `LISTEN/NOTIFY` for live updates) are fair game.

- `docker-compose.dev.yml` runs Postgres on `127.0.0.1:5432` with user, password and database all set to `tether`. The data lives in the `tether_pgdata` volume.
  - Start: `docker compose -f docker-compose.dev.yml up -d --wait`
  - Stop: `docker compose -f docker-compose.dev.yml down`. Add `-v` to also delete the data.
  - psql: `docker compose -f docker-compose.dev.yml exec db psql -U tether`
- The compose file sets `name: tether`, so **every checkout, including T3 worktrees, shares one container and one database**. Migrations from one worktree are visible in all of them. If a branch needs its own database, give it a different `DATABASE_URL` (a new database in the same container is enough: `docker compose -f docker-compose.dev.yml exec db createdb -U tether <name>`).
- Port 5432 can be taken by another Postgres. Set `TETHER_DB_PORT` for compose and change the port in `DATABASE_URL` to match.
- Tests create and drop a `test_tether` database. The `tether` role is a superuser in the container, so this works out of the box.
- `CONN_MAX_AGE` is left at 0. Under ASGI, persistent connections are tied to threads and can pile up. If connection setup becomes a bottleneck, use Django's psycopg connection pool (`OPTIONS: {'pool': True}`, needs `psycopg[pool]`) rather than `CONN_MAX_AGE`.

## Dev-only tooling

The settings add django-browser-reload and django-debug-toolbar only when `DEBUG` is on. `tether/urls.py` adds their URLs only when the app is in `INSTALLED_APPS`. Follow the same pattern for any new dev tool:

- Install it as a dev dependency with `uv add --dev`. It's missing after `uv sync --no-dev`, so check for it with `find_spec(...)` before adding it to settings.
- Also skip it when `TESTING` is true (set from `sys.argv` and `PYTEST_VERSION`). The debug toolbar is skipped in tests this way.
- Register its URLs based on `INSTALLED_APPS`, not on `DEBUG`, so that the URLconf and settings never disagree.

django-browser-reload is a regular dependency (django-tailwind's `reload` extra), but its middleware and URLs are still added only when `DEBUG` is on.

## Async

- Uvicorn serves `ASGI_APPLICATION = 'tether.asgi.application'`. There's no WSGI entry point: `wsgi.py` was deleted on purpose.
- Any middleware you add should support async (`async_capable = True`, or the `sync_and_async_middleware` decorator). Each sync-only middleware in the chain makes Django switch threads on every request.

## Deployment

```sh
uv sync --no-dev
uv run manage.py tailwind build
uv run manage.py collectstatic --no-input
DJANGO_DEBUG=0 DJANGO_SECRET_KEY=… DJANGO_ALLOWED_HOSTS=… uv run uvicorn tether.asgi:application
```

**Open issue: static files aren't served in production yet.** `staticfiles_urlpatterns()` does nothing when debug is off, and uvicorn doesn't serve files. The options are WhiteNoise, or a reverse proxy (nginx/Caddy) serving `STATIC_ROOT` (`staticfiles/`). Neither is set up yet.

`manage.py check --deploy` currently reports the usual warnings for a fresh project: HSTS, SSL redirect, secure cookies and the secret key. Deal with them when a deployment target is chosen.
